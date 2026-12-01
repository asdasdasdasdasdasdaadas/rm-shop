import { useEffect, useState, type ReactNode } from "react";
import { api, date, money, qs, useResource, who, type Data } from "@/lib/api";
import {
  Choice,
  DataTable,
  Empty,
  Failure,
  Field,
  Loading,
  Pager,
  Panel,
  Status,
  useConfirm,
  useNavigate,
  useDirty,
} from "@/components/workspace";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Checkbox } from "@/components/ui/checkbox";
import { Badge } from "@/components/ui/badge";
import { Switch } from "@/components/ui/switch";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
  SheetDescription,
} from "@/components/ui/sheet";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
  DropdownMenuSeparator,
} from "@/components/ui/dropdown-menu";
import {
  Search,
  SlidersHorizontal,
  MoreHorizontal,
  X,
  ChevronRight,
  ArrowLeft,
  Copy as CopyIcon2,
  ExternalLink,
  ArrowDownUp,
  ArrowUp,
  ArrowDown,
} from "lucide-react";
import { toast } from "sonner";
import { Avatar, CountUp } from "@/components/widgets";
import {
  Wallet as WalletIcon,
  Send as SendIcon,
  Smartphone,
  Receipt,
  Copy as CopyIcon,
  Lock,
  LockOpen,
  User as UserIcon,
  MessageSquare,
  Ban,
  PauseCircle,
  Minus,
  Plus,
  History as HistoryIcon,
  MousePointerClick,
  CreditCard,
} from "lucide-react";
import { UserTimeline } from "./leads";
import { UserActivity } from "./activity";
import { PaymentsTable } from "./payments";
import { billKinds, messageKinds } from "./records";
import { attemptsSummary, friendsSummary, inviteTries, paymentSummary, realPaidSummary } from "@/lib/contracts.mjs";
import {
  Accordion,
  AccordionItem,
  AccordionTrigger,
  AccordionContent,
} from "@/components/ui/accordion";
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
} from "@/components/ui/dialog";
const filters: {
  key: string;
  label: string;
  options?: [string, string][];
  type?: string;
}[] = [
  {
    key: "status",
    label: "Статус",
    options: [
      ["", "Любой статус"],
      ["ok", "Активен"],
      ["block", "Заблокирован в магазине"],
      ["bot_block", "Заблокировал бота"],
    ],
  },
  {
    key: "access",
    label: "Доступ к VPN",
    options: [
      ["", "Любой"],
      ["active", "Активные"],
      ["paid", "Активные платные"],
      ["free", "Активные бесплатные"],
      ["trial", "Активные пробные"],
      ["none", "Без активной подписки"],
      ["lapsed", "Платили, но доступ кончился"],
    ],
  },
  {
    key: "paid",
    label: "Оплаты",
    options: [
      ["", "Любые оплаты"],
      ["yes", "Пополняли баланс"],
      ["no", "Ещё не оплачивали"],
    ],
  },
  {
    key: "devices",
    label: "Устройства",
    options: [
      ["", "Любое количество"],
      ["yes", "Есть устройства"],
      ["no", "Нет устройств"],
    ],
  },
  {
    key: "trial",
    label: "Пробный период",
    options: [
      ["", "Любой"],
      ["yes", "Использован"],
      ["no", "Не использован"],
    ],
  },
  {
    key: "online",
    label: "Последний онлайн",
    options: [
      ["", "Любой"],
      ["now", "За 15 минут"],
      ["1h", "За час"],
      ["1d", "За сутки"],
      ["7d", "За неделю"],
      ["30d", "За месяц"],
      ["inactive_1d", "Не заходили сутки"],
      ["inactive_7d", "Не заходили неделю"],
      ["inactive_30d", "Не заходили месяц"],
      ["never", "Ещё не подключались"],
    ],
  },
  {
    key: "bal_sign",
    label: "Баланс",
    options: [
      ["", "Любой баланс"],
      ["pos", "Положительный"],
      ["zero", "Нулевой"],
      ["neg", "Отрицательный"],
    ],
  },
  { key: "bal_min", label: "Баланс от, ₽", type: "number" },
  { key: "bal_max", label: "Баланс до, ₽", type: "number" },
  { key: "traffic_min", label: "Трафик от, ГБ", type: "number" },
  { key: "traffic_max", label: "Трафик до, ГБ", type: "number" },
  { key: "from", label: "Зарегистрировались с", type: "date" },
  { key: "to", label: "Зарегистрировались по", type: "date" },
];
const sort: [string, string][] = [
  ["", "Сначала новые"],
  ["created_asc", "Сначала старые"],
  ["payments_desc", "Больше платежей"],
  ["balance_desc", "Больше денег на балансе"],
  ["balance_asc", "Меньше денег на балансе"],
  ["paid_desc", "Больше оплатили деньгами"],
  ["paid_asc", "Меньше оплатили деньгами"],
  ["invited_desc", "Больше пригласили друзей"],
  ["devices_desc", "Больше устройств"],
  ["devices_asc", "Меньше устройств"],
  ["status_desc", "Сначала активный доступ"],
  ["status_asc", "Сначала заблокированные"],
  ["traffic_desc", "Больше трафика"],
  ["traffic_asc", "Меньше трафика"],
  ["online_desc", "Недавно в сети"],
  ["online_asc", "Давно не заходили"],
];
const traffic = (u: Data) =>
  `${(Math.max(Number(u.used_traffic_bytes) || 0, Number(u.lifetime_traffic_bytes) || 0) / 1073741824).toLocaleString("ru-RU", { maximumFractionDigits: 2 })} ГБ`;
const identity = (u: Data) => (
  <div className="flex items-center gap-3">
    <Avatar row={u} size={34} photo />
    <div className="min-w-0">
    <div className="font-semibold">{who(u)}</div>
    <div className="text-xs text-muted-foreground">
      {u.username ? "@" + u.username + " · " : ""}
      {u.telegram_id}
    </div>
    </div>
  </div>
);
/** The client list's status: deleted account, banned, bot blocked, VPN works now, or not. */
export function clientStatus(u: Data): [string, string] {
  if (u.tg_deleted_at) return ["Удалённый аккаунт", "slate"];
  if (u.sharing_at && u.blocked_at) return ["Заблокирован · шеринг", "red"];
  if (u.blocked_at) return ["Заблокирован", "red"];
  if (u.bot_blocked_at) return ["Блок бота", "orange"];
  if (u.has_access) return ["Активен", "green"];
  return ["Не активен", "slate"];
}
export function StatusPill({ u }: { u: Data }) {
  const [label, tone] = clientStatus(u);
  return <span className={"adm-uc-pill " + tone}><i />{label}</span>;
}
const shortDate = (v: unknown) =>
  v ? new Intl.DateTimeFormat("ru-RU", { timeZone: "Europe/Moscow", day: "2-digit", month: "2-digit", year: "numeric" }).format(new Date(String(v))) : "—";
/** The free trial week (app/trial_week.py): users.trial_week_days is set when it was taken, trial_until when
 * it started (the first connection). Old balance gifts have trial_week_days NULL. */
export function trialWeek(u: Data): { short: string; long: string; tone: "green" | "orange" | "slate" | "red" } | null {
  const days = Number(u.trial_week_days || 0);
  if (!days) return null;
  const n = `${days} дн.`;
  if (!u.trial_until) return { short: `Триал ${n} · ждёт`, long: `${n} · ждёт первого подключения (взял ${date(u.gift_claimed_at)})`, tone: "slate" };
  const until = new Date(String(u.trial_until)).getTime(), left = until - Date.now();
  if (left > 0) {
    const hours = Math.floor(left / 3_600_000);
    const rest = hours >= 24 ? `${Math.ceil(left / 86_400_000)} дн.` : `${hours} ч`;
    return { short: `Триал ${n} · до ${shortDate(u.trial_until)}`, long: `${n} · идёт до ${date(u.trial_until)} (осталось ${rest}), начался ${date(new Date(until - days * 86_400_000).toISOString())}`, tone: hours < 24 ? "orange" : "green" };
  }
  return { short: `Триал ${n} · кончился`, long: `${n} · закончился ${date(u.trial_until)}`, tone: "red" };
}
const trialText = (u: Data) => trialWeek(u)?.long ?? (u.trial_used ? `подарок на баланс (${date(u.gift_claimed_at)})` : "не брал");
/** «до 05.12.2026 · 7 дн.», «без списаний», «кончился». */
export function balanceRunway(u: Data) {
  if (u.billing_paused_at) return "списания на паузе";
  const week = trialWeek(u);
  if (week?.tone === "green" || week?.tone === "orange") return `пробная неделя до ${date(u.trial_until)}`;
  if (u.balance_days == null) return Number(u.billable_devices || 0) ? "" : "нет устройств — не списывается";
  if (Number(u.balance_days) <= 0) return "не хватает на сутки";
  return `до ${shortDate(u.balance_until)} · ${Number(u.balance_days).toLocaleString("ru-RU")} дн.`;
}
export function UsersPage() {
  const navigate = useNavigate(),
    confirm = useConfirm();
  const initial = Object.fromEntries(
    new URLSearchParams(location.hash.split("?")[1] || ""),
  );
  const [values, setValues] = useState<Data>(() => { const { page: _p, ...rest } = initial; return rest; }),
    [search, setSearch] = useState(initial.q || ""),
    [page, setPage] = useState(Number(initial.page) || 1),
    [drawer, setDrawer] = useState(false),
    [draft, setDraft] = useState<Data>({}),
    [selected, setSelected] = useState<number[]>([]),
    [result, setResult] = useState(""),
    [compose, setCompose] = useState(false),
    [bulkText, setBulkText] = useState("");
  useDirty(compose && !!bulkText);
  const resource = useResource("users?" + qs({ ...values, page, limit: 25 })),
    rows = resource.data?.items || [];
  useEffect(() => {
    if (search === (values.q || "")) return;
    const timer = setTimeout(() => {
      setValues((v) => ({ ...v, q: search }));
      setPage(1);
      setSelected([]);
    }, 350);
    return () => clearTimeout(timer);
  }, [search, values.q]);
  useEffect(() => {
    // The filters and the page live in the address: «назад» from a client comes back to the same list.
    const all = { ...values, ...(page > 1 ? { page: String(page) } : {}) };
    history.replaceState(history.state, "", "#users" + (qs(all) ? "?" + qs(all) : ""));
  }, [values, page]);
  useEffect(() => {
    // «open» from other screens (Лиды, Почему уходят): the client page, with this list to come back to.
    if (!values.open) return;
    const id = String(values.open);
    setValues(({ open: _open, ...rest }) => rest);
    navigate("client?" + qs({ id }));
  }, [values.open]);
  const openClient = (u: Data) => navigate("client?" + qs({ id: String(u.telegram_id) }));
  const apply = (next: Data) => {
    setValues(next);
    setSearch(next.q || "");
    setPage(1);
    setSelected([]);
  };
  const sortable = (key: string, label: string) => {
    const direction =
      values.sort === `${key}_desc`
        ? "descending"
        : values.sort === `${key}_asc`
          ? "ascending"
          : "none";
    const next = direction === "descending" ? "asc" : "desc";
    const Icon =
      direction === "descending"
        ? ArrowDown
        : direction === "ascending"
          ? ArrowUp
          : ArrowDownUp;
    return {
      sortDirection: direction as "ascending" | "descending" | "none",
      label: (
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className={`-ml-3 whitespace-nowrap ${direction !== "none" ? "text-foreground bg-accent" : "text-muted-foreground"}`}
          title={`Сортировать по ${next === "asc" ? "возрастанию" : "убыванию"}`}
          aria-label={`${label}: сортировать по ${next === "asc" ? "возрастанию" : "убыванию"}`}
          onClick={() => apply({ ...values, sort: `${key}_${next}` })}
        >
          {label}
          <Icon className="size-3.5" aria-hidden="true" />
        </Button>
      ),
    };
  };
  const bulk = (action: string, label: string) =>
    confirm({
      title: label,
      description: `Действие будет применено к ${selected.length} выбранным пользователям.`,
      danger: ["delete", "block"].includes(action),
      phrase: action === "delete" ? "УДАЛИТЬ" : undefined,
      action: async () => {
        const r = await api("users/bulk", { action, ids: selected });
        setResult(
          `Обработано ${r.done || 0} из ${r.total || selected.length}. Ошибок: ${r.failed || 0}, пропущено: ${r.skipped || 0}.`,
        );
        setSelected([]);
        await resource.reload();
      },
    });
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap gap-2">
        {[
          ["Все", {}],
          ["Без первой оплаты", { paid: "no" }],
          ["Без устройств", { devices: "no" }],
          ["Не заходили неделю", { online: "inactive_7d" }],
          ["Баланс закончился", { bal_max: "0" }],
        ].map(([label, value]) => (
          <Button
            key={String(label)}
            variant={
              JSON.stringify(values) === JSON.stringify(value)
                ? "secondary"
                : "outline"
            }
            size="sm"
            onClick={() => apply(value as Data)}
          >
            {String(label)}
          </Button>
        ))}
      </div>
      <div className="flex flex-wrap gap-3">
        <div className="relative flex-1 min-w-56">
          <Search className="absolute left-3 top-3 size-4 text-muted-foreground" />
          <Input
            className="pl-9"
            aria-label="Найти пользователя"
            placeholder="Имя, @username или Telegram ID"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        </div>
        <div className="w-52">
          <Choice
            value={values.sort || ""}
            options={sort}
            label="Сортировка"
            onChange={(v) => apply({ ...values, sort: v })}
          />
        </div>
        <Button
          variant="outline"
          onClick={() => {
            setDraft(values);
            setDrawer(true);
          }}
        >
          <SlidersHorizontal />
          Фильтры
          {Object.keys(values).filter(
            (k) => values[k] && !["q", "sort", "churn_days", "churn_source", "churn_label", "lead_label", "open"].includes(k),
          ).length > 0 && (
            <Badge variant="secondary">
              {
                Object.keys(values).filter(
                  (k) => values[k] && !["q", "sort", "churn_days", "churn_source", "churn_label", "lead_label", "open"].includes(k),
                ).length
              }
            </Badge>
          )}
        </Button>
      </div>
      <div className="flex justify-end">
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" size="sm">
              Дополнительные действия
              <MoreHorizontal />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem
              className="text-destructive"
              disabled={
                !resource.data?.total ||
                resource.data.total > 500 ||
                !!values.funnel_step ||
                !!values.churn ||
                !!values.lead ||
                resource.loading ||
                !!resource.error
              }
              onSelect={() =>
                confirm({
                  title: "Удалить всех по текущим фильтрам?",
                  description: `Будут удалены ${resource.data?.total} пользователей, включая записи на других страницах. Профили и устройства восстановить нельзя.`,
                  danger: true,
                  phrase: "УДАЛИТЬ",
                  label: "Удалить пользователей",
                  action: async () => {
                    const r = await api("users/bulk", {
                      ...values,
                      action: "delete",
                      all_matching: true,
                    });
                    setResult(
                      `Удалено ${r.done} из ${r.total}. Ошибок: ${r.failed || 0}.`,
                    );
                    setSelected([]);
                    await resource.reload();
                  },
                })
              }
            >
              Удалить по фильтрам (до 500)
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
      <div className="flex flex-wrap gap-2">
        {Object.entries(values)
          .filter(([k, v]) => v && !["churn_days", "churn_source", "churn_label", "lead_label", "open"].includes(k))
          .map(([k, v]) => {
            const f = filters.find((f) => f.key === k);
            return (
              <Button
                key={k}
                variant="secondary"
                size="sm"
                onClick={() => {
                  const next = { ...values };
                  delete next[k];
                  if (k === "churn") ["churn_days", "churn_source", "churn_label"].forEach((x) => delete next[x]);
                  if (k === "lead") delete next.lead_label;
                  apply(next);
                }}
              >
                {f?.label ||
                  (
                    {
                      q: "Поиск",
                      sort: "Сортировка",
                      funnel_step: "Этап воронки",
                      churn: "Почему ушли",
                      lead: "Лиды",
                      invited_by: "Пригласил ID",
                    } as Data
                  )[k] ||
                  k}
                :{" "}
                {(k === "churn" && values.churn_label) ||
                  (k === "lead" && values.lead_label) ||
                  f?.options?.find(([key]) => key === v)?.[1] ||
                  sort.find(([key]) => k === "sort" && key === v)?.[1] ||
                  String(v)}
                <X className="size-3" />
              </Button>
            );
          })}
        {Object.values(values).some(Boolean) && (
          <Button variant="ghost" size="sm" onClick={() => apply({})}>
            Сбросить всё
          </Button>
        )}
      </div>
      {resource.error ? (
        <Failure message={resource.error} retry={resource.reload} />
      ) : !resource.data ? (
        <Loading />
      ) : (
        <>
          <div className="md:hidden space-y-3">
            {rows.map((u: Data) => (
              <div
                key={u.telegram_id}
                className="border rounded-xl bg-card p-4 space-y-4"
              >
                <div className="flex items-center justify-between gap-3">
                  <div className="flex items-center gap-3">
                    <Checkbox
                      aria-label={`Выбрать ${who(u)}`}
                      checked={selected.includes(u.telegram_id)}
                      onCheckedChange={(v) =>
                        setSelected((s) =>
                          v
                            ? [...s, u.telegram_id]
                            : s.filter((id) => id !== u.telegram_id),
                        )
                      }
                    />
                    {identity(u)}
                  </div>
                  <Button size="sm" variant="outline" onClick={() => openClient(u)}>
                    Открыть
                  </Button>
                </div>
                <div className="grid grid-cols-2 gap-3 text-sm">
                  <div className="col-span-2 flex flex-wrap items-center gap-2">
                    <StatusPill u={u} />
                    {u.ever_paid || Number(u.real_paid_count) > 0 ? <Badge variant="secondary">Пополнения</Badge> : u.trial_used ? <Badge variant="outline" title={trialText(u)}>{trialWeek(u)?.short ?? "Триал"}</Badge> : null}
                  </div>
                  <div>
                    <p className="text-xs text-muted-foreground">Баланс</p>
                    <p className="font-medium mt-1">{money(u.balance_rub)}</p>
                    {balanceRunway(u) && <p className="text-xs text-muted-foreground">{balanceRunway(u)}</p>}
                  </div>
                  <div>
                    <p className="text-xs text-muted-foreground">Платежи</p>
                    <p className="font-medium mt-1">{money(u.real_paid_rub)} · {Number(u.real_paid_count || 0)}</p>
                  </div>
                  <div>
                    <p className="text-xs text-muted-foreground">Приглашения</p>
                    <p className="mt-1">{Number(u.invited_count || 0)}</p>
                  </div>
                  <div>
                    <p className="text-xs text-muted-foreground">Регистрация</p>
                    <p className="mt-1">{date(u.created_at)}</p>
                  </div>
                </div>
              </div>
            ))}
            {!rows.length && (
              <Empty
                title="Пользователи не найдены"
                description="Измените условия поиска."
              />
            )}
          </div>
          <div className="hidden md:block">
            <DataTable
              loading={resource.loading}
              rows={rows}
              empty={
                <Empty
                  title="Пользователи не найдены"
                  description="Попробуйте другое имя или измените фильтры."
                  action={
                    <Button variant="outline" onClick={() => apply({})}>
                      Сбросить фильтры
                    </Button>
                  }
                />
              }
              columns={[
                {
                  key: "select",
                  label: (
                    <Checkbox
                      aria-label="Выбрать пользователей на странице"
                      checked={
                        rows.length > 0 &&
                        rows.every((r: Data) =>
                          selected.includes(r.telegram_id),
                        )
                          ? true
                          : rows.some((r: Data) =>
                                selected.includes(r.telegram_id),
                              )
                            ? "indeterminate"
                            : false
                      }
                      onCheckedChange={(v) =>
                        setSelected(
                          v ? rows.map((r: Data) => r.telegram_id) : [],
                        )
                      }
                    />
                  ),
                  cell: (u) => (
                    <Checkbox
                      aria-label={`Выбрать ${who(u)}`}
                      checked={selected.includes(u.telegram_id)}
                      onCheckedChange={(v) =>
                        setSelected((s) =>
                          v
                            ? [...s, u.telegram_id]
                            : s.filter((id) => id !== u.telegram_id),
                        )
                      }
                    />
                  ),
                },
                {
                  key: "name",
                  label: "Клиент",
                  cell: (u) => (
                    <button className="text-left hover:underline" onClick={() => openClient(u)}>
                      {identity(u)}
                    </button>
                  ),
                },
                {
                  key: "kind",
                  label: "Триал / пополнения",
                  cell: (u) =>
                    u.ever_paid || Number(u.real_paid_count) > 0 ? (
                      <Badge variant="secondary">Пополнения</Badge>
                    ) : u.trial_used ? (
                      <Badge variant="outline" title={trialText(u)}>{trialWeek(u)?.short ?? "Триал"}</Badge>
                    ) : (
                      <span className="text-muted-foreground text-xs">не начинал</span>
                    ),
                },
                {
                  key: "paid",
                  ...sortable("paid", "Сумма платежей"),
                  cell: (u) => (
                    <span className="whitespace-nowrap tabular-nums" title={realPaidSummary(u)}>
                      {Number(u.real_paid_rub) > 0 ? money(u.real_paid_rub) : "—"}
                    </span>
                  ),
                },
                {
                  key: "payments",
                  ...sortable("payments", "Платежей"),
                  cell: (u) => <span className="tabular-nums">{Number(u.real_paid_count || 0) || "—"}</span>,
                },
                {
                  key: "invited",
                  ...sortable("invited", "Приглашения"),
                  cell: (u) => (
                    <span className="whitespace-nowrap" title={`${friendsSummary(u)}\nПопытки: ${attemptsSummary(u)}`}>
                      {Number(u.invited_count || 0)}
                      {Number(u.invited_paid) > 0 && <span className="text-muted-foreground"> · {u.invited_paid} опл.</span>}
                    </span>
                  ),
                },
                {
                  key: "status",
                  ...sortable("status", "Статус"),
                  cell: (u) => <StatusPill u={u} />,
                },
                {
                  key: "balance",
                  ...sortable("balance", "Баланс"),
                  cell: (u) => (
                    <div className="whitespace-nowrap">
                      <div className={"tabular-nums " + (Number(u.balance_rub) <= 0 ? "text-destructive font-medium" : "")}>{money(u.balance_rub)}</div>
                      {balanceRunway(u) && <div className="text-xs text-muted-foreground">{balanceRunway(u)}</div>}
                    </div>
                  ),
                },
                {
                  key: "created",
                  ...sortable("created", "Регистрация"),
                  cell: (u) => <span className="whitespace-nowrap tabular-nums" title={date(u.created_at)}>{shortDate(u.created_at)}</span>,
                },
                {
                  key: "open",
                  label: "",
                  cell: (u) => (
                    <Button size="sm" variant="ghost" aria-label={`Открыть ${who(u)}`} onClick={() => openClient(u)}>
                      <ChevronRight />
                    </Button>
                  ),
                },
              ]}
            />
          </div>
          <Pager
            page={page}
            total={resource.data.total || 0}
            onChange={(p) => {
              setPage(p);
              setSelected([]);
            }}
          />
        </>
      )}
      {result && (
        <p role="status" className="rounded-lg border p-4 text-sm">
          {result}
        </p>
      )}
      {!!selected.length && (
        <div className="sticky bottom-4 flex items-center justify-between gap-3 rounded-xl border bg-background p-4 shadow-lg z-20">
          <span className="text-sm">Выбрано: {selected.length}</span>
          <div className="flex gap-2">
            <Button variant="ghost" onClick={() => setSelected([])}>
              Снять выбор
            </Button>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button>
                  Действия
                  <MoreHorizontal />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                <DropdownMenuItem onSelect={() => setCompose(true)}>
                  Написать выбранным
                </DropdownMenuItem>
                {[
                  ["cabinet_link", "Отправить ссылку в кабинет"],
                  ["trial_reset", "Сбросить пробный период"],
                  ["pause_billing", "Отключить списания"],
                  ["resume_billing", "Включить списания"],
                  ["unblock", "Разблокировать"],
                  ["reissue", "Перевыпустить подписки"],
                  ["block", "Заблокировать"],
                  ["delete", "Удалить пользователей"],
                ].map(([a, l]) => (
                  <DropdownMenuItem
                    key={a}
                    onSelect={() => bulk(a, l)}
                    className={a === "delete" ? "text-destructive" : ""}
                  >
                    {l}
                  </DropdownMenuItem>
                ))}
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        </div>
      )}
      <Dialog open={compose} onOpenChange={setCompose}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Сообщение выбранным клиентам</DialogTitle>
            <DialogDescription>
              Получателей: {selected.length}. Отправка начнётся после
              подтверждения.
            </DialogDescription>
          </DialogHeader>
          <Textarea
            aria-label="Текст выбранным клиентам"
            rows={7}
            maxLength={3500}
            value={bulkText}
            onChange={(e) => setBulkText(e.target.value)}
          />
          <Button
            disabled={!bulkText.trim() || !selected.length}
            onClick={() =>
              confirm({
                title: "Отправить выбранным пользователям?",
                description: `Получателей: ${selected.length}\n\n${bulkText}`,
                label: "Отправить",
                action: async () => {
                  const r = await api("users/bulk", {
                    action: "message",
                    ids: selected,
                    text: bulkText,
                  });
                  setResult(
                    r.queued || r.running
                      ? "Рассылка запущена. Статус — в разделе «Рассылки»."
                      : `Обработано ${r.done || 0} из ${r.total || selected.length}. Ошибок: ${r.failed || 0}.`,
                  );
                  setBulkText("");
                  setCompose(false);
                  setSelected([]);
                },
              })
            }
          >
            Проверить отправку
          </Button>
        </DialogContent>
      </Dialog>
      <Sheet open={drawer} onOpenChange={setDrawer}>
        <SheetContent className="overflow-y-auto sm:max-w-lg">
          <SheetHeader>
            <SheetTitle>Фильтры пользователей</SheetTitle>
            <SheetDescription>
              Условия применяются вместе. Даты указаны по Москве.
            </SheetDescription>
          </SheetHeader>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-5 py-6">
            {filters.map((f) => (
              <Field key={f.key} label={f.label}>
                {f.options ? (
                  <Choice
                    value={draft[f.key] || ""}
                    label={f.label}
                    options={f.options}
                    onChange={(v) => setDraft({ ...draft, [f.key]: v })}
                  />
                ) : (
                  <Input
                    aria-label={f.label}
                    type={f.type}
                    value={draft[f.key] || ""}
                    onChange={(e) =>
                      setDraft({ ...draft, [f.key]: e.target.value })
                    }
                  />
                )}
              </Field>
            ))}
          </div>
          <Button
            className="w-full"
            onClick={() => {
              apply(draft);
              setDrawer(false);
            }}
          >
            Показать пользователей
          </Button>
        </SheetContent>
      </Sheet>
    </div>
  );
}
const heroTone = (u: Data) =>
  u.tg_deleted_at || u.blocked_at ? "red" : u.billing_paused_at ? "orange" : String(u.panel_status || "").toUpperCase() === "ACTIVE" ? "green" : "slate";
const heroStatus = (u: Data) =>
  u.tg_deleted_at ? "Аккаунт Telegram удалён" : u.sharing_at && u.blocked_at ? "Шеринг — заблокирован" : u.blocked_at ? "Заблокирован" : u.billing_paused_at ? "Списания на паузе" : String(u.panel_status || "").toUpperCase() === "ACTIVE" ? "Доступ активен" : "Нет доступа";
// «онлайн» on the card: VPN carried traffic in the last 15 minutes.
const isOnline = (u: Data) => !!u.last_online_at && Date.now() - new Date(u.last_online_at).getTime() < 15 * 60 * 1000;
const heroAlert = (u: Data) =>
  u.tg_deleted_at ? "Аккаунт Telegram удалён" : u.sharing_at && u.blocked_at ? "Клиент заблокирован за шеринг" : u.blocked_at ? "Клиент заблокирован" : u.billing_paused_at ? "Списания на паузе" : "";
const accessHint = (u: Data) =>
  String(u.panel_status || "").toUpperCase() === "ACTIVE" ? "доступ активен" : "пополните, чтобы вернуть доступ";
function UserDetail({
  user,
  onChange,
  onClose,
  navigate,
  onDirty,
  embedded = false,
  tab: tabProp,
  onTab,
}: {
  embedded?: boolean;
  tab?: string;
  onTab?: (tab: string) => void;
  user: Data;
  onDirty: (dirty: boolean) => void;
  onChange: () => Promise<void>;
  onClose: () => void;
  navigate: (p: string) => void;
}) {
  const [u, setUser] = useState(user),
    [ownTab, setOwnTab] = useState("summary"),
    [amount, setAmount] = useState(""),
    [text, setText] = useState("");
  const tab = tabProp || ownTab,
    setTab = (v: string) => (onTab ? onTab(v) : setOwnTab(v));
  useEffect(() => setUser(user), [user]);
  const confirm = useConfirm();
  useDirty(!!amount || !!text);
  useEffect(() => {
    onDirty(!!amount || !!text);
    return () => onDirty(false);
  }, [amount, text, onDirty]);
  const devices = useResource(
      tab === "devices" ? `users/${u.telegram_id}/devices` : null,
    ),
    billing = useResource(
      tab === "history" ? `billing?q=${u.telegram_id}&limit=25` : null,
    ),
    autopay = useResource(tab === "summary" ? `users/${u.telegram_id}/autopay` : null);
  const ap: Data | null = autopay.data?.autopay || null;
  const apAct = async (action: string) => {
    await api(`users/${u.telegram_id}/autopay`, { action });
    await autopay.reload();
    await onChange();
    toast.success(action === "cancel" ? "Автопополнение отключено" : "Проверили в CISPay");
  };
  const copyId = async () => {
    await navigator.clipboard.writeText(String(u.telegram_id));
    toast.success("ID скопирован");
  };
  const act = async (path: string, body: Data) => {
    const r = await api(`users/${u.telegram_id}/${path}`, body);
    if (r.balance_rub !== undefined)
      setUser({ ...u, balance_rub: r.balance_rub });
    if (r.blocked !== undefined)
      setUser({ ...u, blocked_at: r.blocked ? "yes" : null });
    if (r.paused !== undefined)
      setUser({ ...u, billing_paused_at: r.paused ? "yes" : null });
    if (r.gift_unlimited !== undefined)
      setUser({ ...u, gift_unlimited: r.gift_unlimited });
    await onChange();
    toast.success("Изменения сохранены");
  };
  return (
    <div className={embedded ? "space-y-5" : "pt-7 space-y-5"}>
      {!embedded && <header className="adm-uc-head">
        <span className="adm-uc-ava">
          <Avatar row={u} size={76} />
          {isOnline(u) && <i aria-label="в сети" />}
        </span>
        <div className="min-w-0">
          <h2>{who(u)}</h2>
          <div className="adm-uc-meta">
            <span className={"adm-uc-pill " + heroTone(u)}><i />{heroStatus(u)}</span>
            {isOnline(u) && <span className="adm-uc-pill green">онлайн</span>}
            {u.username && <span>@{u.username}</span>}
            <span>{u.telegram_id}</span>
            <button type="button" className="adm-uc-copy" aria-label="Скопировать ID" onClick={copyId}>
              <CopyIcon />
            </button>
          </div>
        </div>
      </header>}
      {heroAlert(u) && (
        <div className={"adm-uc-alert " + heroTone(u)}>
          {u.billing_paused_at && !u.blocked_at && !u.tg_deleted_at ? <PauseCircle /> : <Ban />}
          {heroAlert(u)}
        </div>
      )}
      <div className="adm-uc-actions">
        <button type="button" className="primary" onClick={() => { setTab("summary"); setTimeout(() => document.getElementById("adm-amount")?.focus(), 60); }}>
          <WalletIcon />Пополнить
        </button>
        <button
          type="button"
          onClick={() =>
            confirm({
              title: u.blocked_at ? "Разблокировать клиента?" : "Заблокировать клиента?",
              description: "Изменится доступ пользователя к сервису.",
              danger: !u.blocked_at,
              action: () => act("block", { blocked: !u.blocked_at }),
            })
          }
        >
          {u.blocked_at ? <LockOpen /> : <Lock />}
          {u.blocked_at ? "Разблокировать" : "Заблокировать"}
        </button>
        <button type="button" onClick={() => setTab("message")}>
          <SendIcon />Написать
        </button>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <button type="button"><MoreHorizontal />Ещё</button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuItem onSelect={() => setTab("payments")}>Платежи клиента</DropdownMenuItem>
            <DropdownMenuItem
              onSelect={() =>
                confirm({
                  title: "Сбросить пробный период?",
                  description: "Пользователь сможет получить пробный доступ повторно.",
                  action: () => act("trial-reset", {}),
                })
              }
            >
              Сбросить пробный период
            </DropdownMenuItem>
            <DropdownMenuItem
              onSelect={() =>
                confirm({
                  title: u.billing_paused_at ? "Включить списания?" : "Отключить списания?",
                  description: "Изменение относится только к этому пользователю.",
                  action: () => act("billing-pause", { paused: !u.billing_paused_at }),
                })
              }
            >
              {u.billing_paused_at ? "Включить" : "Отключить"} списания
            </DropdownMenuItem>
            <DropdownMenuSeparator />
            <DropdownMenuItem
              className="text-destructive"
              onSelect={() =>
                confirm({
                  title: "Удалить пользователя?",
                  description: `Будут удалены профиль, устройства и связанные данные клиента ${u.telegram_id}. Это действие нельзя отменить.`,
                  danger: true,
                  phrase: String(u.telegram_id),
                  label: "Удалить",
                  action: async () => {
                    await act("delete", {});
                    onClose();
                  },
                })
              }
            >
              Удалить пользователя
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
      <Tabs value={tab} onValueChange={setTab}>
        <TabsList className="adm-uc-tabs">
          {([
            ["summary", "Основное", <UserIcon key="u" />],
            ["activity", "Действия", <MousePointerClick key="a" />],
            ["devices", "Устройства", <Smartphone key="d" />],
            ["payments", "Платежи", <CreditCard key="p" />],
            ["events", "История", <HistoryIcon key="e" />],
            ["history", "Операции", <Receipt key="r" />],
            ["bot-messages", "Сообщения", <MessageSquare key="m" />],
            ["message", "Написать", <SendIcon key="s" />],
          ] as [string, string, ReactNode][]).map(([v, label, icon]) => (
            <TabsTrigger key={v} value={v}>
              {icon}
              {label}
            </TabsTrigger>
          ))}
        </TabsList>
        <TabsContent value="summary" className="space-y-4 pt-4">
          <section className="adm-uc-card">
            <div className="adm-uc-line">
              <span>Баланс</span>
              <b className="adm-uc-big"><CountUp value={Number(u.balance_rub || 0)} format={(n) => money(Math.round(n))} /></b>
            </div>
            <div className="adm-uc-line adm-uc-sub">
              <span title={realPaidSummary(u)}>оплатил деньгами {money(Math.round(Number(u.real_paid_rub || 0)))}</span>
              <span>{accessHint(u)}</span>
            </div>
          </section>
          {ap && (
            <section className="adm-uc-card">
              <div className="adm-uc-line">
                <span>
                  Автопополнение · {ap.status_label}
                  <small className="adm-uc-hint block">
                    {money(ap.amount)} раз в {ap.interval_days} дн. через СБП
                    {ap.status === "active" && ap.next_charge_at ? ` · следующее ${date(ap.next_charge_at)}` : ""}
                    {ap.fails ? ` · неудачных списаний: ${ap.fails}` : ""}
                    {ap.reason ? ` · ${ap.reason}` : ""}
                  </small>
                </span>
                <b>{ap.charges ? `${ap.charges} × · ${money(ap.charged_rub)}` : "—"}</b>
              </div>
              {(ap.history || []).length > 0 && (
                <div className="adm-uc-line adm-uc-sub">
                  <span>{(ap.history as Data[]).slice(0, 5).map((c) => `${date(c.at)} ${c.ok ? "+" + money(c.amount) : "не прошло"}`).join(" · ")}</span>
                </div>
              )}
              {["active", "pending"].includes(ap.status) && (
                <div className="mt-3 flex flex-wrap gap-2">
                  <button type="button" className="adm-uc-save" onClick={() => void apAct("refresh").catch((e) => toast.error(String(e.message || e)))}>Проверить в CISPay</button>
                  <button
                    type="button"
                    className="adm-uc-save"
                    onClick={() =>
                      confirm({
                        title: "Отключить автопополнение?",
                        description: `${who(u)} · ${u.telegram_id}\nПодписку отменим в CISPay, привязка СБП удалится. ${ap.status === "active" ? "Клиенту придёт сообщение. " : ""}Баланс не изменится. Включить снова сможет только сам клиент, новой оплатой.`,
                        danger: true,
                        label: "Отключить",
                        action: () => apAct("cancel"),
                      })
                    }
                  >
                    Отключить
                  </button>
                </div>
              )}
            </section>
          )}
          <div className="adm-uc-grid">
            <section className="adm-uc-card">
              <div className="adm-uc-line">
                <span>Изменить баланс</span>
              </div>
              <div className="adm-uc-step">
                <div className="adm-uc-stepper">
                  <button type="button" aria-label="Минус 100 ₽" onClick={() => setAmount(String(Number(amount || 0) - 100))}><Minus /></button>
                  <input
                    id="adm-amount"
                    aria-label="Сумма изменения баланса"
                    type="number"
                    placeholder="0"
                    value={amount}
                    onChange={(e) => setAmount(e.target.value)}
                  />
                  <button type="button" aria-label="Плюс 100 ₽" onClick={() => setAmount(String(Number(amount || 0) + 100))}><Plus /></button>
                </div>
                <button
                  type="button"
                  className="adm-uc-save"
                  disabled={!Number(amount) || !Number.isInteger(Number(amount)) || Math.abs(Number(amount)) > 1000000}
                  onClick={() =>
                    confirm({
                      title: "Изменить баланс",
                      description: `${who(u)} · ${u.telegram_id}\nСейчас: ${money(u.balance_rub)}\nИзменение: ${money(amount)}\nПосле операции: ${money(Number(u.balance_rub || 0) + Number(amount))}`,
                      label: "Применить",
                      action: async () => {
                        await act("balance", { amount: Number(amount) });
                        setAmount("");
                      },
                    })
                  }
                >
                  Применить
                </button>
              </div>
              <p className="adm-uc-hint">плюс — начисление, минус — списание</p>
            </section>
            <section className="adm-uc-card">
              <div className="adm-uc-line">
                <span>Устройства</span>
                <b>{Number(u.device_count || 0)}</b>
              </div>
              <div className="adm-uc-line adm-uc-sub">
                <span>трафик</span>
                <span>{traffic(u)}</span>
              </div>
              <button type="button" className="adm-uc-save mt-3" onClick={() => setTab("devices")}>Открыть устройства</button>
            </section>
          </div>
          <CasesCard u={u} onChange={onChange} />
          <section className="adm-uc-card">
            <label className="adm-uc-line">
              <span>
                Дарить друзьям без ограничений
                <small className="adm-uc-hint block">подарки за счёт сервиса, с баланса не списываются</small>
              </span>
              <Switch
                checked={!!u.gift_unlimited}
                onCheckedChange={(on) =>
                  confirm({
                    title: on ? "Разрешить безлимитные подарки?" : "Убрать безлимит подарков?",
                    description: on
                      ? `${who(u)} сможет дарить друзьям любые суммы за счёт сервиса. Право можно забрать в любой момент.`
                      : `${who(u)} снова сможет дарить только деньги, которые внёс сам.`,
                    label: on ? "Разрешить" : "Убрать",
                    action: () => act("gift-unlimited", { on }),
                  })
                }
              />
            </label>
          </section>
          <dl className="adm-uc-rows">
            {([
              ["Telegram ID", <span key="id" className="inline-flex items-center gap-2">{u.telegram_id}<button type="button" className="adm-uc-copy" aria-label="Скопировать ID" onClick={copyId}><CopyIcon /></button></span>],
              ["Username", u.username ? "@" + u.username : "—"],
              ["Зарегистрировался", date(u.created_at)],
              ["Был в сети", date(u.last_online_at)],
              ["Пробный период", trialText(u)],
              ["Пригласивший", u.referred_by || "—"],
              ["Оплатил деньгами", realPaidSummary(u)],
              ["Оплаты", paymentSummary(u)],
              ["Последняя оплата", date(u.last_paid_at)],
              ["Друзья", friendsSummary(u)],
              ["Попытки пригласить", attemptsSummary(u)],
              ["Срок подписки", date(u.expire_at)],
            ] as [string, ReactNode][]).map(([k, v]) => (
              <div key={k}>
                <dt>{k}</dt>
                <dd>{v}</dd>
              </div>
            ))}
          </dl>
        </TabsContent>
        <TabsContent value="devices" className="pt-4">
          {devices.error ? (
            <Failure message={devices.error} retry={devices.reload} />
          ) : !devices.data ? (
            <Loading />
          ) : (
            <DataTable
              rows={devices.data.items || []}
              columns={[
                { key: "title", label: "Устройство" },
                { key: "platform", label: "Платформа" },
                {
                  key: "status",
                  label: "Доступ",
                  cell: (r) => <Status value={r.status} />,
                },
                {
                  key: "last_online_at",
                  label: "Онлайн",
                  cell: (r) => date(r.last_online_at),
                },
                { key: "traffic", label: "Трафик", cell: traffic },
                {
                  key: "actions",
                  label: "Действия",
                  cell: (r) => (
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={!r.id}
                      onClick={() =>
                        confirm({
                          title: `Перевыпустить ссылку: ${r.title || "Устройство"}?`,
                          description:
                            "Старая ссылка перестанет работать. Пользователь получит в чат новую ссылку от поддержки и инструкцию по замене подписки.",
                          label: "Перевыпустить и отправить",
                          action: async () => {
                            const result = await api(
                              `users/${u.telegram_id}/devices/${r.id}/reissue`,
                              {},
                            );
                            if (result.notified)
                              toast.success(
                                "Ссылка перевыпущена и отправлена пользователю",
                              );
                            else
                              toast.error(
                                `Ссылка перевыпущена, но сообщение не отправлено: ${result.error || "ошибка доставки"}. Повторите отправку в разделе «Сообщения», не перевыпуская ссылку снова.`,
                                { duration: 15000 },
                              );
                            if (result.warning)
                              toast.warning(result.warning, {
                                duration: 15000,
                              });
                            void devices.reload();
                          },
                        })
                      }
                    >
                      Перевыпустить ссылку
                    </Button>
                  ),
                },
              ]}
            />
          )}
        </TabsContent>
        {tab === "devices" && <NodeLogs u={u} />}
        {tab === "devices" && !!devices.data?.items?.length && (
          <Accordion type="multiple" className="mt-4">
            {devices.data.items.map((d: Data, i: number) => (
              <AccordionItem key={d.id || i} value={String(d.id || i)}>
                <AccordionTrigger>
                  Диагностика: {d.title || "Устройство"}
                </AccordionTrigger>
                <AccordionContent>
                  <dl className="grid grid-cols-2 gap-4 text-sm">
                    {[
                      ["Первое подключение", date(d.first_connected_at)],
                      ["Открытие подписки", date(d.sub_last_opened_at)],
                      [
                        "Нода",
                        d.node?.name || d.node?.hostname || "Нет данных",
                      ],
                      ["Приложение", d.user_agent || "Нет данных"],
                      ["Сохранённый трафик", traffic(d)],
                    ].map(([label, value]) => (
                      <div key={String(label)} className="min-w-0">
                        <dt className="text-xs text-muted-foreground">
                          {label}
                        </dt>
                        <dd className="mt-1 break-words">{value}</dd>
                      </div>
                    ))}
                  </dl>
                  <h4 className="font-medium mt-5 mb-2">
                    IP-адреса за 30 дней
                    {(d.ips || []).length ? ` · ${(d.ips || []).length}` : ""}
                  </h4>
                  {(d.ips || []).length ? (
                    (d.ips || []).map((v: Data) => (
                      <div
                        className="text-xs py-2 border-t flex flex-wrap items-baseline gap-x-3 gap-y-1"
                        key={v.ip}
                      >
                        <code className="font-mono text-sm">{v.ip}</code>
                        {v.isp && <span>{v.isp}</span>}
                        <span className="text-muted-foreground">
                          последний раз {date(v.last_seen)} · впервые {date(v.first_seen)}
                        </span>
                        {Number(v.others) > 0 && (
                          <span className="rounded-full px-2 py-0.5 bg-amber-500/15 text-amber-600 dark:text-amber-400">
                            этот IP ещё у {v.others} {Number(v.others) === 1 ? "клиента" : "клиентов"}
                          </span>
                        )}
                      </div>
                    ))
                  ) : (
                    <p className="text-sm text-muted-foreground">
                      Пока нет данных. IP собираются раз в 10 минут, если панель это поддерживает.
                    </p>
                  )}
                  <h4 className="font-medium mt-5 mb-2">HWID-сессии</h4>
                  {(d.sessions || []).length ? (
                    (d.sessions || []).map((v: Data, j: number) => (
                      <p
                        className="text-xs py-2 border-t break-words"
                        key={v.hwid || j}
                      >
                        {[v.platform, v.model, v.hwid]
                          .filter(Boolean)
                          .join(" · ")}
                        {v.updatedAt ? " · " + date(v.updatedAt) : ""}
                      </p>
                    ))
                  ) : (
                    <p className="text-sm text-muted-foreground">
                      Панель не вернула сессии.
                    </p>
                  )}
                </AccordionContent>
              </AccordionItem>
            ))}
          </Accordion>
        )}
        <TabsContent value="activity" className="pt-4">
          {tab === "activity" && <UserActivity telegramId={u.telegram_id} navigate={navigate} />}
        </TabsContent>
        <TabsContent value="payments" className="pt-4">
          {tab === "payments" && <PaymentsTable user={String(u.telegram_id)} />}
        </TabsContent>
        <TabsContent value="events" className="pt-4">
          {tab === "events" && <UserTimeline telegramId={u.telegram_id} />}
        </TabsContent>
        <TabsContent value="bot-messages" className="pt-4">
          <UserBotMessages telegramId={u.telegram_id} />
        </TabsContent>
        <TabsContent value="history" className="pt-4">
          {billing.error ? (
            <Failure message={billing.error} retry={billing.reload} />
          ) : !billing.data ? (
            <Loading />
          ) : (
            <DataTable
              rows={billing.data.items || []}
              columns={[
                {
                  key: "created_at",
                  label: "Дата",
                  cell: (r) => date(r.created_at),
                },
                {
                  key: "kind",
                  label: "Операция",
                  cell: (r) => billKinds[r.kind] || r.kind,
                },
                { key: "amount", label: "Сумма", cell: (r) => money(r.amount) },
                {
                  key: "balance_after",
                  label: "После",
                  cell: (r) => money(r.balance_after),
                },
              ]}
            />
          )}
        </TabsContent>
        <TabsContent value="message" className="space-y-4 pt-4">
          <Field
            label="Сообщение в Telegram"
            hint="Будет отправлено только этому пользователю."
          >
            <Textarea
              aria-label="Сообщение клиенту"
              value={text}
              onChange={(e) => setText(e.target.value)}
              maxLength={3500}
              rows={6}
            />
          </Field>
          <Button
            disabled={!text.trim()}
            onClick={() =>
              confirm({
                title: "Отправить сообщение?",
                description: `Получатель: ${who(u)} (${u.telegram_id})\n\n${text}`,
                label: "Отправить",
                action: async () => {
                  await api(`users/${u.telegram_id}/message`, { text });
                  setText("");
                  toast.success("Сообщение отправлено");
                },
              })
            }
          >
            Отправить сообщение
          </Button>
          <Button
            variant="outline"
            onClick={() =>
              confirm({
                title: "Отправить ссылку в кабинет?",
                description: `Ссылка придёт в Telegram пользователю ${who(u)}.`,
                label: "Отправить",
                action: async () => {
                  await api(`users/${u.telegram_id}/cabinet-link`, {});
                  toast.success("Ссылка отправлена");
                },
              })
            }
          >
            Отправить вход в кабинет
          </Button>
        </TabsContent>
      </Tabs>
    </div>
  );
}

function UserBotMessages({ telegramId }: { telegramId: number }) {
  const [page, setPage] = useState(1),
    [source, setSource] = useState(""),
    [status, setStatus] = useState("");
  const resource = useResource(
    `users/${telegramId}/messages?${qs({ page, source, status })}`,
  );
  return (
    <div className="space-y-4">
      <p className="text-sm text-muted-foreground">
        Сохранённые исходящие сообщения, от новых к старым. Даты по Москве.
        Сообщения, которые раньше не записывались в журнал, здесь отсутствуют.
      </p>
      <div className="grid gap-2 sm:grid-cols-2">
        <Choice
          label="Источник сообщения"
          value={source}
          options={[
            ["", "Все сообщения"],
            ["auto", "Автоматические"],
            ["manual", "Ручные"],
          ]}
          onChange={(v) => {
            setSource(v);
            setPage(1);
          }}
        />
        <Choice
          label="Статус доставки"
          value={status}
          options={[
            ["", "Любой статус"],
            ["sent", "Доставлено"],
            ["failed", "Ошибка"],
          ]}
          onChange={(v) => {
            setStatus(v);
            setPage(1);
          }}
        />
      </div>
      <Button
        variant="outline"
        disabled={resource.loading}
        onClick={() => void resource.reload()}
      >
        Обновить историю
      </Button>
      {resource.error ? (
        <Failure message={resource.error} retry={resource.reload} />
      ) : !resource.data ? (
        <Loading />
      ) : (
        <>
          {!resource.data.items?.length ? (
            <Empty
              title="Сообщений пока нет"
              description="Попробуйте изменить фильтры. Здесь появятся сообщения, сохранённые ботом."
            />
          ) : (
            resource.data.items.map((m: Data) => (
              <article key={m.id} className="rounded-lg border p-4 space-y-3">
                <div className="flex flex-wrap justify-between gap-2">
                  <div>
                    <h4 className="text-sm font-medium">
                      {m.title || messageKinds[m.kind] || m.kind}
                    </h4>
                    <p className="text-xs text-muted-foreground mt-1">
                      {date(m.created_at)} ·{" "}
                      {m.source === "manual" ? "Ручное" : "Автоматическое"} · #
                      {m.id}
                    </p>
                  </div>
                  <Status value={m.status} />
                </div>
                <p className="text-sm whitespace-pre-wrap break-words [overflow-wrap:anywhere]">
                  {m.body || "Без текста"}
                </p>
                {m.status === "failed" && m.extra?.error && (
                  <p className="text-xs text-destructive break-words">
                    {String(m.extra.error)}
                  </p>
                )}
              </article>
            ))
          )}
          <Pager
            page={page}
            total={resource.data.total || 0}
            limit={20}
            onChange={setPage}
          />
        </>
      )}
    </div>
  );
}

// Кейсы с лягушкой (app/frog_cases.py): how many wait and how many frogs the person has; give some, with a message in the bot.
const caseWord = (n: number) => (n % 10 === 1 && n % 100 !== 11 ? "кейс" : n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 12 || n % 100 > 14) ? "кейса" : "кейсов");
function CasesCard({ u, onChange }: { u: Data; onChange: () => Promise<void> }) {
  const res = useResource(`users/${u.telegram_id}/cases`);
  const [n, setN] = useState(3), [note, setNote] = useState(""), [notify, setNotify] = useState(true);
  const confirm = useConfirm();
  const c: Data = res.data || {};
  const total = Number(c.total || 48);
  const ok = Number.isInteger(n) && n >= 1 && n <= 50;
  const msg = `🎁 Вам ${n === 1 ? "подарили кейс" : `подарили ${n} ${caseWord(n)}`} с лягушкой!${note.trim() ? "\n\n" + note.trim() : ""}\n\nВнутри одна из 48 лягушек — бывают легендарные.`;
  const give = async () => {
    const r: Data = await api(`users/${u.telegram_id}/cases`, { count: n, note: note.trim(), notify });
    await res.reload();
    await onChange();
    setNote("");
    if (notify && !r.sent) toast.warning(`Выдали ${n} ${caseWord(n)}, но сообщение не дошло${r.error_sent ? `: ${r.error_sent}` : ""}`);
    else toast.success(`Выдали ${n} ${caseWord(n)}${notify ? " · уведомление отправлено" : ""}`);
  };
  return (
    <section className="adm-uc-card">
      <div className="adm-uc-line">
        <span>
          Кейсы с лягушкой
          <small className="adm-uc-hint block">
            {res.data ? `ждут открытия: ${Number(c.left || 0)} · лягушек ${Number(c.owned_count || 0)} из ${total}${c.skin_name ? ` · на главной «${c.skin_name}»` : ""}` : "загружаем…"}
          </small>
        </span>
        <b>{Number(c.left || 0)}</b>
      </div>
      <div className="adm-uc-step mt-3">
        <div className="adm-uc-stepper">
          <button type="button" aria-label="Минус кейс" onClick={() => setN(Math.max(1, n - 1))}><Minus /></button>
          <input aria-label="Сколько кейсов" type="number" min={1} max={50} value={n} onChange={(e) => setN(Number(e.target.value))} />
          <button type="button" aria-label="Плюс кейс" onClick={() => setN(Math.min(50, n + 1))}><Plus /></button>
        </div>
        <div className="flex gap-1.5">
          {[1, 3, 5].map((x) => (
            <button key={x} type="button" className={"adm-case-pre" + (n === x ? " on" : "")} onClick={() => setN(x)}>{x}</button>
          ))}
        </div>
      </div>
      <Textarea className="mt-3" rows={2} placeholder="Сообщение от вас (необязательно), например: Спасибо, что с нами!" value={note} onChange={(e) => setNote(e.target.value.slice(0, 300))} />
      <label className="adm-uc-line mt-3">
        <span>
          Уведомить в боте
          <small className="adm-uc-hint block">придёт сообщение с кнопкой «Открыть кейс»; в кабинете покажем подарок при входе</small>
        </span>
        <Switch checked={notify} onCheckedChange={setNotify} />
      </label>
      {notify && <pre className="adm-case-msg">{msg}<span>Открыть кейс 🎁</span></pre>}
      <button
        type="button"
        className="adm-case-give mt-3"
        disabled={!ok}
        onClick={() =>
          confirm({
            title: `Выдать ${n} ${caseWord(n)}?`,
            description: `${who(u)} · ${u.telegram_id}\nСейчас ждут: ${Number(c.left || 0)}\nПосле: ${Number(c.left || 0) + n}${notify ? "\nКлиенту придёт сообщение в бот." : "\nБез уведомления."}`,
            label: "Выдать",
            action: give,
          })
        }
      >
        Выдать {n} {caseWord(n)}
      </button>
    </section>
  );
}

// Xray logs from the nodes (app/node_logs.py): the likely reason per device and the latest lines.
function NodeLogs({ u }: { u: Data }) {
  const res = useResource(`users/${u.telegram_id}/node-logs`);
  const [all, setAll] = useState(false);
  const d: Data = res.data || {};
  if (res.error) return <Failure message={res.error} retry={res.reload} />;
  if (!res.data) return null;
  const lines: Data[] = d.lines || [];
  const devices: Data[] = d.devices || [];
  const watch = async (id: number) => {
    await api(`users/${u.telegram_id}/node-logs`, { device_id: id });
    await res.reload();
    toast.success("Собираем логи этого устройства 24 часа");
  };
  return (
    <section className="adm-uc-card mt-4">
      <div className="adm-uc-line">
        <span>
          Почему нет трафика
          <small className="adm-uc-hint block">
            {d.enabled
              ? "по панели и по логам xray с нод за 24 часа; новые устройства и «без трафика» собираются сами"
              : "по данным панели; агент на нодах не установлен — команда ниже"}
          </small>
        </span>
        <button type="button" className="adm-uc-save" onClick={() => res.reload()}>Обновить</button>
      </div>
      {devices.map((x: Data) => (
        <div key={x.id} className="adm-nl-dev">
          <div className="flex items-start justify-between gap-3">
            <b>{x.title}{x.app ? <small className="adm-uc-hint"> · {x.app}</small> : null}</b>
            {d.enabled && !x.watched && (
              <button type="button" className="adm-uc-hint underline shrink-0" onClick={() => watch(x.id)}>
                Следить 24 ч
              </button>
            )}
          </div>
          {x.panel?.verdict ? (
            <div className="mt-1">
              <span className="adm-uc-hint">По панели: </span>{x.panel.verdict}
              {!!(x.panel.details || []).length && <small className="adm-uc-hint block mt-1">{x.panel.details.join(" · ")}</small>}
            </div>
          ) : (
            <small className="adm-uc-hint block mt-1">Панель не ответила или устройство ещё не создано в ней</small>
          )}
          {x.isp && <small className="adm-uc-hint block mt-1">Провайдер: {x.isp}</small>}
          {d.enabled && x.verdict && (
            <div className="mt-2">
              <span className="adm-uc-hint">Логи ноды: </span>{x.verdict}
              {!!(x.details || []).length && <small className="adm-uc-hint block mt-1">{x.details.join(" · ")}</small>}
            </div>
          )}
        </div>
      ))}
      {!!lines.length && (
        <div className="adm-nl-lines">
          {(all ? lines : lines.slice(0, 30)).map((l: Data, i: number) => (
            <div key={i} className={"adm-nl-line k-" + l.kind} title={l.isp ? `${l.isp}\n${l.raw}` : l.raw}>
              <span>{new Date(l.at).toLocaleTimeString("ru-RU")}</span>
              <span>{l.label}</span>
              <span>{l.dest || l.ip}</span>
              <span>{l.node}{l.device ? ` · ${l.device}` : ""}</span>
            </div>
          ))}
          {lines.length > 30 && !all && (
            <button type="button" className="adm-uc-hint underline mt-2" onClick={() => setAll(true)}>
              Показать все {lines.length}
            </button>
          )}
        </div>
      )}
      <NodeLogsHelp command={d.install_command || ""} agents={d.agents || []} />
    </section>
  );
}

function Code({ children }: { children: string }) {
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(children);
      toast.success("Скопировано");
    } catch {
      toast.error("Не скопировалось — выделите текст вручную");
    }
  };
  return (
    <div className="adm-nl-code">
      <pre>{children}</pre>
      <button type="button" className="adm-uc-hint underline" onClick={copy}>Копировать</button>
    </div>
  );
}

function NodeLogsHelp({ command, agents }: { command: string; agents: Data[] }) {
  const broken = agents.some((a) => (a.problems || []).length);
  return (
    <details className="adm-nl-help" open={!agents.length || broken}>
      <summary>
        Агент на нодах{" "}
        <small className="adm-uc-hint">
          {agents.length ? `${agents.filter((a) => a.alive).length} из ${agents.length} на связи` : "не установлен"}
        </small>
      </summary>
      <p>
        Агент на ноде читает логи Xray и счётчики трафика по людям, за которыми бот следит: новые устройства,
        «без трафика» и «Следить 24 ч». Он показывает, доходит ли соединение, принимает ли нода ключ, проходит ли
        рукопожатие и возвращаются ли ответы. Выполните команду на каждой ноде под root, больше ничего не нужно.
      </p>
      {command ? (
        <Code>{command}</Code>
      ) : (
        <p className="adm-uc-hint">Укажите публичный адрес бота (WEBAPP_PUBLIC_URL): по нему нода скачивает агента.</p>
      )}
      <p className="adm-uc-hint">
        Имя ноды в списке — имя сервера. Своё имя: <code>… | sudo NODE_NAME=Германия-1 bash</code>. Логи агента:{" "}
        <code>journalctl -u rm-node-agent -f</code>.
      </p>
      {!!agents.length && (
        <div className="mt-2">
          {agents.map((a) => (
            <div key={a.node} className="adm-nl-dev">
              <b>{a.alive && !(a.problems || []).length ? "✅" : "⚠️"} {a.node}</b>
              <small className="adm-uc-hint">
                {" "}· был на связи {new Date(a.seen_at).toLocaleString("ru-RU")}
                {a.outdated ? " · обновится сам" : ""}
              </small>
              {(a.problems || []).map((p: string) => (
                <small key={p} className="adm-uc-hint block">{p}</small>
              ))}
            </div>
          ))}
        </div>
      )}
    </details>
  );
}

const AUTOPAY_LABEL: Record<string, string> = { active: "Автопополнение включено", pending: "Автопополнение ждёт подтверждения", cancelled: "Автопополнение отключено", failed: "Автопополнение не прошло" };
function CopyButton({ value, what }: { value: string; what: string }) {
  return (
    <button
      type="button"
      className="adm-uc-copy"
      aria-label={`Скопировать ${what}`}
      onClick={async () => {
        await navigator.clipboard.writeText(value);
        toast.success(`${what[0].toUpperCase()}${what.slice(1)} скопирован${what.endsWith("а") ? "а" : ""}`);
      }}
    >
      <CopyIcon2 />
    </button>
  );
}
/** «Клиент» as its own page: the list's menu stays, «назад» returns to the list with its filters. */
export function ClientPage({ id }: { id: string }) {
  const navigate = useNavigate();
  const res = useResource(/^\d+$/.test(id) ? `users/${id}` : null);
  const [tab, setTab] = useState("summary");
  const back = () => (history.state?.app ? history.back() : navigate("users"));
  const u: Data | null = res.data?.user || null;
  const head = (
    <button type="button" className="adm-cl-back" onClick={back}>
      <ArrowLeft />К клиентам
    </button>
  );
  if (!/^\d+$/.test(id)) return <div className="space-y-4">{head}<Empty title="Клиент не указан" /></div>;
  if (res.error) return <div className="space-y-4">{head}<Failure message={res.error} retry={res.reload} /></div>;
  if (!u) return <div className="space-y-4">{head}<Loading /></div>;
  const tg = u.username ? `https://t.me/${u.username}` : `tg://user?id=${u.telegram_id}`;
  const invited = Number(u.invited_count || 0);
  const runway = balanceRunway(u);
  const info: [string, ReactNode][] = [
    ["Telegram ID", <span className="inline-flex items-center gap-1 tabular-nums">{u.telegram_id}<CopyButton value={String(u.telegram_id)} what="ID" /></span>],
    ["Регистрация", date(u.created_at)],
    ["Последнее VPN-подключение", u.last_online_at ? date(u.last_online_at) : "не подключался"],
    ["Первое подключение", u.first_online_at ? date(u.first_online_at) : "—"],
    [
      "Пригласил",
      u.referrer ? (
        <button type="button" className="adm-cl-link" onClick={() => navigate("client?" + qs({ id: String(u.referrer.telegram_id) }))}>
          {who(u.referrer)}{u.referrer.username && u.referrer.first_name ? ` · @${u.referrer.username}` : ""}
        </button>
      ) : u.referred_by ? String(u.referred_by) : "пришёл сам",
    ],
    [
      "Приглашённые",
      <span className="inline-flex items-center gap-2">
        <span className="tabular-nums" title={friendsSummary(u)}>{invited}{Number(u.invited_paid) > 0 ? ` · ${u.invited_paid} опл.` : ""}</span>
        {invited > 0 && (
          <button type="button" className="adm-cl-link" onClick={() => navigate("users?" + qs({ invited_by: String(u.telegram_id) }))}>Показать</button>
        )}
      </span>,
    ],
    ["Пробный период", trialText(u)],
  ];
  const tiles: [string, ReactNode, string, (() => void) | null][] = [
    ["Заплачено", money(u.real_paid_rub || 0), `${Number(u.real_paid_count || 0)} плат.`, () => setTab("payments")],
    ["Баланс", money(u.balance_rub || 0), runway || "—", () => setTab("history")],
    ["Устройства", String(Number(u.device_count || 0)), u.device_titles || "нет устройств", () => setTab("devices")],
    ["Логов", Number(u.activity_count || 0).toLocaleString("ru-RU"), "действия и события", () => setTab("activity")],
  ];
  return (
    <div className="space-y-5">
      {head}
      <section className="adm-cl-hero">
        <span className="adm-uc-ava">
          <Avatar row={u} size={72} photo />
          {isOnline(u) && <i aria-label="в сети" />}
        </span>
        <div className="min-w-0 flex-1">
          <h1>{who(u)}</h1>
          <div className="adm-uc-meta">
            {u.username && <span className="inline-flex items-center gap-1">@{u.username}<CopyButton value={"@" + u.username} what="логин" /></span>}
            <span className="inline-flex items-center gap-1 tabular-nums">ID {u.telegram_id}<CopyButton value={String(u.telegram_id)} what="ID" /></span>
          </div>
          <div className="adm-uc-meta mt-2">
            <StatusPill u={u} />
            {isOnline(u) && <span className="adm-uc-pill green">онлайн</span>}
            {(u.ever_paid || Number(u.real_paid_count) > 0 || !trialWeek(u)) && <span className="adm-uc-pill slate">{u.ever_paid || Number(u.real_paid_count) > 0 ? "Пополнения" : u.trial_used ? "Триал" : "Не начинал"}</span>}
            {trialWeek(u) && <span className={"adm-uc-pill " + trialWeek(u)!.tone} title={trialText(u)}>{trialWeek(u)!.short}</span>}
            {u.billing_paused_at && <span className="adm-uc-pill orange">списания на паузе</span>}
            {u.autopay_status && AUTOPAY_LABEL[u.autopay_status] && <span className="adm-uc-pill slate">{AUTOPAY_LABEL[u.autopay_status]}</span>}
          </div>
        </div>
        <a className="adm-cl-tg" href={tg} target="_blank" rel="noreferrer">
          <ExternalLink />Открыть в Telegram
        </a>
      </section>
      <section className="adm-cl-grid">
        <dl className="adm-cl-info">
          {info.map(([k, v]) => (
            <div key={k}><dt>{k}</dt><dd>{v}</dd></div>
          ))}
        </dl>
        <div className="adm-cl-links">
          <p>Реферальная ссылка (бот)</p>
          <div className="adm-cl-ref">
            <code>{u.ref_link}</code>
            <CopyButton value={String(u.ref_link)} what="ссылка" />
          </div>
        </div>
      </section>
      <section className="adm-cl-tiles">
        {tiles.map(([k, v, hint, onClick]) => (
          <button key={k} type="button" onClick={onClick || undefined}>
            <span>{k}</span>
            <b className="tabular-nums">{v}</b>
            <small>{hint}</small>
          </button>
        ))}
      </section>
      <section className="adm-cl-body adm-client">
        <UserDetail
          embedded
          user={u}
          tab={tab}
          onTab={setTab}
          navigate={navigate}
          onDirty={noop}
          onChange={async () => { await res.reload(); }}
          onClose={() => navigate("users")}
        />
      </section>
    </div>
  );
}
const noop = () => {};
