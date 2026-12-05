// «Финансы → Платежи»: every invoice and payment — архивная касса, RollyPay, Telegram Stars, TON — paid or not
// (app/payments_admin.py), and one payment's card.
import { useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Sheet, SheetContent, SheetHeader, SheetTitle, SheetDescription } from "@/components/ui/sheet";
import { Choice, DataTable, Empty, Failure, Loading, Pager, useNavigate } from "@/components/workspace";
import { Avatar } from "@/components/widgets";
import { money, qs, useHashParam, useResource, who, type Data } from "@/lib/api";
import { toast } from "sonner";
import {
  ArrowDown, ArrowDownUp, ArrowUp, CalendarDays, Copy, CreditCard, Gem, Receipt, RefreshCw, Star, User, Wallet, X,
} from "lucide-react";

const STATES: [string, string][] = [
  ["", "Все"],
  ["paid", "Оплачен"],
  ["pending", "Ожидает оплаты"],
  ["cancelled", "Отменён"],
  ["error", "Ошибка"],
];
const PROVIDERS: [string, string][] = [
  ["", "Все провайдеры"],
  ["legacy", "Архивная касса"],
  ["stars", "Telegram Stars"],
  ["ton", "TON"],
  ["rollypay", "RollyPay (старая касса)"],
];
const stamp = (v: unknown) =>
  v
    ? new Intl.DateTimeFormat("ru-RU", {
        timeZone: "Europe/Moscow", day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
      }).format(new Date(String(v)))
    : "—";
const shortId = (r: Data) => (r.provider === "stars" ? "★" + r.ref : r.ref.length > 14 ? r.ref.slice(0, 12) + "…" : r.ref);
export const nativeAmount = (r: Data) =>
  r.currency === "XTR"
    ? `${Number(r.native).toLocaleString("ru-RU")} ⭐`
    : r.currency === "TON"
      ? `${Number(r.native).toLocaleString("ru-RU", { maximumFractionDigits: 4 })} TON`
      : money(r.native);
// Why an invoice was not paid, in the provider's words.
const RAW: Record<string, string> = {
  mismatch: "сумма не совпала, не зачислен", expired: "счёт истёк", refunded: "возврат",
  created: "не оплачен", pending: "не оплачен", sent: "не оплачен",
};
const BONUS: Record<string, string> = { first: "за первую оплату", return: "за возвращение" };

async function copy(value: string, what: string) {
  await navigator.clipboard.writeText(value);
  toast.success(`${what} скопирован`);
}
function CopyBtn({ value, what }: { value: string; what: string }) {
  return (
    <button type="button" className="adm-pay-copy" aria-label={`Скопировать ${what}`} onClick={(e) => { e.stopPropagation(); void copy(value, what); }}>
      <Copy />
    </button>
  );
}
export function StatePill({ r }: { r: Data }) {
  return <span className={"adm-pay-state " + r.state}>{r.state_label}</span>;
}
function ProviderMark({ provider }: { provider: string }) {
  const icon = provider === "stars" ? <Star /> : provider === "ton" ? <Gem /> : <CreditCard />;
  return <span className={"adm-pay-prov " + provider}>{icon}</span>;
}

/** The payments table. On the client page `user` is fixed and the filters stay out of the address. */
export function PaymentsTable({ user = "" }: { user?: string }) {
  const navigate = useNavigate();
  const inHash = !user;
  const hash = {
    q: useHashParam("q", ""), status: useHashParam("status", ""), provider: useHashParam("provider", ""),
    from: useHashParam("from", ""), to: useHashParam("to", ""), sort: useHashParam("sort", "date_desc"),
  };
  const local = {
    q: useState(""), status: useState(""), provider: useState(""), from: useState(""), to: useState(""), sort: useState("date_desc"),
  };
  const pick = (k: keyof typeof hash) => (inHash ? hash[k] : local[k]) as [string, (v: string) => void];
  const [q, setQ] = pick("q"), [status, setStatus] = pick("status"), [provider, setProvider] = pick("provider"),
    [from, setFrom] = pick("from"), [to, setTo] = pick("to"), [sort, setSort] = pick("sort");
  const [page, setPage] = useState(1), [draft, setDraft] = useState(q), [open, setOpen] = useState<string | null>(null);
  const res = useResource(`orders?${qs({ q, status, provider, user, from, to, sort, page: String(page), limit: "30" })}`);
  const d = res.data;
  const reset = (fn: (v: string) => void) => (v: string) => { fn(v); setPage(1); };
  const filtered = !!(q || status || provider || from || to);
  const sorter = (key: string, label: string) => {
    const dir = sort === `${key}_desc` ? "descending" : sort === `${key}_asc` ? "ascending" : "none";
    const Icon = dir === "descending" ? ArrowDown : dir === "ascending" ? ArrowUp : ArrowDownUp;
    return {
      sortDirection: dir as "ascending" | "descending" | "none",
      name: label,
      label: (
        <button type="button" className="adm-act-sort" onClick={() => reset(setSort)(`${key}_${dir === "descending" ? "asc" : "desc"}`)}>
          {label} <Icon className="inline size-3.5" />
        </button>
      ),
    };
  };
  const counts: Data = d?.counts || {};
  return (
    <div className="space-y-4">
      <form className="flex flex-wrap items-end gap-2" onSubmit={(e) => { e.preventDefault(); reset(setQ)(draft.trim()); }}>
        {!user && (
          <label className="text-xs text-muted-foreground space-y-1 grow min-w-[220px]">
            <span className="block">Поиск</span>
            <Input value={draft} placeholder="ID платежа, Telegram ID или @username" onChange={(e) => setDraft(e.target.value)} />
          </label>
        )}
        <div className="w-52"><Choice label="Провайдер" value={provider} onChange={reset(setProvider)} options={PROVIDERS} /></div>
        <label className="text-xs text-muted-foreground space-y-1"><span className="block">С</span><Input type="date" value={from} max={to || undefined} onChange={(e) => reset(setFrom)(e.target.value)} /></label>
        <label className="text-xs text-muted-foreground space-y-1"><span className="block">По</span><Input type="date" value={to} min={from || undefined} onChange={(e) => reset(setTo)(e.target.value)} /></label>
        {!user && <Button type="submit">Найти</Button>}
      </form>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="adm-pay-chips" role="tablist" aria-label="Статус платежа">
          {STATES.map(([k, label]) => {
            const n = k ? Number(counts[k] || 0) : Number(d?.total || 0);
            return (
              <button key={k || "all"} type="button" role="tab" aria-selected={status === k} className={k} onClick={() => reset(setStatus)(k)}>
                {label} <b className="tabular-nums">{d ? n.toLocaleString("ru-RU") : "…"}</b>
              </button>
            );
          })}
        </div>
        <div className="flex items-center gap-2 text-sm">
          {d && <span className="text-muted-foreground">Оплачено <b className="text-foreground tabular-nums">{money(d.paid_rub)}</b></span>}
          {filtered && (
            <Button variant="ghost" size="sm" onClick={() => { [setQ, setStatus, setProvider, setFrom, setTo].forEach((f) => f("")); setDraft(""); setPage(1); }}>
              <X /> Сбросить
            </Button>
          )}
          <Button variant="ghost" size="sm" disabled={res.loading} aria-label="Обновить" onClick={() => void res.reload()}>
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
            tableClass="adm-pay adm-cards"
            rows={(d?.items || []).map((r: Data) => ({ ...r, id: r.key }))}
            empty={<Empty title={filtered ? "Под фильтры ничего не подошло" : "Платежей пока нет"} />}
            columns={[
              {
                key: "ref",
                label: "ID",
                cell: (r: Data) => (
                  <span className="adm-pay-id">
                    <button type="button" title="Открыть платёж" onClick={() => setOpen(r.key)}>
                      <Receipt />#{shortId(r)}
                    </button>
                    <CopyBtn value={r.ref} what="ID платежа" />
                  </span>
                ),
              },
              ...(user
                ? []
                : [{
                    key: "user",
                    label: "Пользователь",
                    cell: (r: Data) => (
                      <button type="button" className="adm-pay-user" onClick={() => navigate("client?" + qs({ id: String(r.telegram_id) }))}>
                        <Avatar row={r} size={30} photo />
                        <span className="min-w-0">
                          <b>{r.username ? "@" + r.username : who(r)}</b>
                          <small>{r.username && r.first_name ? r.first_name + " · " : ""}{r.telegram_id}</small>
                        </span>
                      </button>
                    ),
                  }]),
              {
                key: "amount",
                ...sorter("amount", "Сумма"),
                cell: (r: Data) => (
                  <div className="whitespace-nowrap tabular-nums">
                    <div className="font-medium">{nativeAmount(r)}</div>
                    {r.currency !== "RUB" && <small className="text-muted-foreground">{r.estimated ? "≈ " : ""}{money(r.rub)}</small>}
                  </div>
                ),
              },
              {
                key: "bonus",
                label: "Скидка",
                cell: (r: Data) =>
                  r.bonus_rub ? (
                    <span className="adm-pay-bonus" title={`Бонус ${BONUS[r.bonus_kind] || ""}: зачислено сверх оплаты`}>+{money(r.bonus_rub)}</span>
                  ) : (
                    <span className="text-muted-foreground">—</span>
                  ),
              },
              {
                key: "provider",
                label: "Провайдер",
                cell: (r: Data) => (
                  <span className="adm-pay-provider">
                    <ProviderMark provider={r.provider} />
                    <span>
                      <b>{r.provider_label}</b>
                      {r.method_label && r.method_label !== r.provider_label && <small>{r.method_label}</small>}
                    </span>
                  </span>
                ),
              },
              { key: "state", label: "Статус", cell: (r: Data) => <StatePill r={r} /> },
              { key: "date", ...sorter("date", "Дата · МСК"), cell: (r: Data) => <span className="tabular-nums whitespace-nowrap">{stamp(r.created_at)}</span> },
            ]}
          />
          {d && <Pager page={page} total={d.total} limit={d.limit} onChange={setPage} />}
        </>
      )}
      <PaymentSheet paymentKey={open} onClose={() => setOpen(null)} onUser={user ? undefined : (id) => { setOpen(null); navigate("client?" + qs({ id: String(id) })); }} />
    </div>
  );
}

function Row({ label, children, copyValue }: { label: string; children: ReactNode; copyValue?: string }) {
  return (
    <div className="adm-pay-row">
      <dt>{label}</dt>
      <dd>
        <span className="min-w-0 break-all">{children}</span>
        {copyValue && <CopyBtn value={copyValue} what={label} />}
      </dd>
    </div>
  );
}

/** One payment: amount, state, the client, and what the provider knows about it. */
export function PaymentSheet({ paymentKey, onClose, onUser }: { paymentKey: string | null; onClose: () => void; onUser?: (id: number) => void }) {
  const res = useResource(paymentKey ? `orders/${encodeURIComponent(paymentKey)}` : null);
  const r: Data | null = res.data?.item || null;
  return (
    <Sheet open={!!paymentKey} onOpenChange={(v) => !v && onClose()}>
      <SheetContent className="overflow-y-auto sm:max-w-2xl">
        <SheetHeader>
          <SheetTitle>{r ? `Платёж #${shortId(r)}` : "Платёж"}</SheetTitle>
          <SheetDescription>
            {r ? `${r.provider_label} · ${stamp(r.created_at)}${r.username ? " · @" + r.username : ""}` : "Загружаем…"}
          </SheetDescription>
        </SheetHeader>
        {res.error ? (
          <Failure message={res.error} retry={res.reload} />
        ) : !r ? (
          <Loading />
        ) : (
          <div className="space-y-4 px-4 pb-6">
            <section className="adm-pay-hero">
              <span className={"adm-pay-hero-icon " + r.state}><Wallet /></span>
              <div className="min-w-0">
                <b className="tabular-nums">{nativeAmount(r)}</b>
                <p>{r.description}{r.currency !== "RUB" ? ` · ${r.estimated ? "≈ " : ""}${money(r.rub)}` : ""}</p>
                <div className="flex flex-wrap gap-2 mt-2">
                  <StatePill r={r} />
                  <span className="adm-pay-state slate">{r.provider_label}</span>
                </div>
              </div>
            </section>
            <div className="grid grid-cols-2 gap-3">
              <div className="adm-pay-mini"><CreditCard /><span><small>Провайдер</small><b>{r.method_label || r.provider_label}</b></span></div>
              <div className="adm-pay-mini"><CalendarDays /><span><small>Дата</small><b>{stamp(r.created_at)}</b></span></div>
            </div>
            <section className="adm-pay-box">
              <h3><User />Пользователь</h3>
              <dl>
                <Row label="Пользователь">{who(r)}{r.username && r.first_name ? ` · @${r.username}` : ""}</Row>
                <Row label="Telegram ID" copyValue={String(r.telegram_id)}>{r.telegram_id}</Row>
              </dl>
              {onUser && (
                <Button variant="ghost" className="w-full mt-2" onClick={() => onUser(r.telegram_id)}>
                  <User /> Открыть карточку пользователя
                </Button>
              )}
            </section>
            <section className="adm-pay-box">
              <h3><Receipt />Платёж</h3>
              <dl>
                <Row label="ID" copyValue={r.ref}>{r.ref}</Row>
                <Row label="Сумма">{nativeAmount(r)}{r.currency !== "RUB" ? ` · ${r.estimated ? "≈ " : ""}${money(r.rub)}` : ""}</Row>
                {r.bonus_rub > 0 && <Row label="Скидка">+{money(r.bonus_rub)} бонусом {BONUS[r.bonus_kind] || ""}</Row>}
                <Row label="Статус">{r.state_label}{(r.state === "error" || r.state === "cancelled") && r.raw_status ? ` · ${RAW[r.raw_status] || r.raw_status}` : ""}</Row>
                <Row label="Создан">{stamp(r.created_at)}</Row>
                {r.paid_at && <Row label="Оплачен">{stamp(r.paid_at)}</Row>}
                {r.failed_at && <Row label="Ошибка оплаты">{stamp(r.failed_at)}</Row>}
                {r.valid_until && <Row label="Действовал до">{stamp(r.valid_until)}</Row>}
                <Row label="Описание">{r.description}</Row>
                {r.plan_code && <Row label="Код тарифа">{r.plan_code}</Row>}
              </dl>
            </section>
            <section className="adm-pay-box">
              <h3><CreditCard />Провайдер</h3>
              <dl>
                <Row label="Провайдер">{r.provider_label}</Row>
                {r.method_label && r.method_label !== r.provider_label && <Row label="Способ">{r.method_label}</Row>}
                <Row label={r.provider === "ton" ? "Хеш транзакции" : "ID у провайдера"} copyValue={r.provider_ref || undefined}>{r.provider_ref || "—"}</Row>
                {r.provider === "ton" && <Row label="Отправитель" copyValue={r.sender || undefined}>{r.sender || "—"}</Row>}
                {r.rate_rub != null && <Row label="Курс">{Number(r.rate_rub).toLocaleString("ru-RU")} ₽ за TON</Row>}
                {r.pay_url && <Row label="Ссылка на оплату" copyValue={r.pay_url}>{r.pay_url}</Row>}
              </dl>
            </section>
            {r.state === "paid" && (
              <section className="adm-pay-box">
                <h3><Wallet />Деньги</h3>
                <dl>
                  <Row label="Оплачено">{r.estimated ? "≈ " : ""}{money(r.rub)}</Row>
                  <Row label="Комиссия">{r.fee_rub ? money(r.fee_rub) : "—"}</Row>
                  <Row label="После комиссии">{money(r.net_rub)}</Row>
                  {r.bonus_rub > 0 && <Row label="Бонус сверху">{money(r.bonus_rub)}</Row>}
                </dl>
              </section>
            )}
          </div>
        )}
      </SheetContent>
    </Sheet>
  );
}

export function PaymentsPage() {
  return <PaymentsTable />;
}
