import React, { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import "./style.css";

async function api(path, options = {}) {
  const response = await fetch(`/api${path}`, { credentials: "same-origin", ...options });
  const data = response.status === 204 ? null : await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data?.detail || `Ошибка ${response.status}`);
  return data;
}

const localToday = () => {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
};

function App() {
  const [authenticated, setAuthenticated] = useState(false);
  const [password, setPassword] = useState("");
  const [tab, setTab] = useState("receipt");
  const [options, setOptions] = useState(null);
  const [receipts, setReceipts] = useState([]);
  const [expenses, setExpenses] = useState([]);
  const [activeReceipt, setActiveReceipt] = useState(null);
  const [expensePreview, setExpensePreview] = useState(null);
  const [expenseDraft, setExpenseDraft] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  async function refresh() {
    const [nextOptions, nextReceipts, nextExpenses] = await Promise.all([
      api("/options"), api("/receipts"), api("/expenses"),
    ]);
    setOptions(nextOptions);
    setReceipts(nextReceipts);
    setExpenses(nextExpenses);
  }

  useEffect(() => {
    api("/me").then(() => setAuthenticated(true)).catch(() => {});
  }, []);

  useEffect(() => {
    if (authenticated) refresh().catch((e) => setError(e.message));
  }, [authenticated]);

  async function login(event) {
    event.preventDefault(); setBusy(true); setError("");
    try { await api("/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ password }) }); setPassword(""); setAuthenticated(true); }
    catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }

  async function logout() {
    await api("/logout", { method: "POST" }).catch(() => {});
    setAuthenticated(false); setActiveReceipt(null); setExpensePreview(null);
  }

  async function uploadReceipt(event) {
    const file = event.target.files?.[0]; event.target.value = "";
    if (!file) return;
    setBusy(true); setError(""); setNotice("Распознаю чек. Это может занять несколько секунд…");
    try {
      const body = new FormData(); body.append("file", file);
      const result = await api("/receipts", { method: "POST", body });
      setActiveReceipt(result); await refresh(); setNotice("Чек распознан. Проверьте позиции и подтвердите запись.");
    } catch (e) { setError(e.message); setNotice(""); await refresh().catch(() => {}); }
    finally { setBusy(false); }
  }

  async function saveItem(index, changes) {
    if (!activeReceipt) return;
    setBusy(true); setError("");
    try {
      const result = await api(`/receipts/${activeReceipt.record.receipt_id}/items/${index}`, {
        method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(changes),
      });
      setActiveReceipt(result); await refresh();
    } catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }

  async function confirmReceipt() {
    if (!activeReceipt) return;
    setBusy(true); setError("");
    try {
      const result = await api(`/receipts/${activeReceipt.record.receipt_id}/confirm`, { method: "POST" });
      setActiveReceipt(result); await refresh(); setNotice("Чек записан в Google Sheets.");
    } catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }

  async function reparseReceipt() {
    if (!activeReceipt) return;
    setBusy(true); setError("");
    try { setActiveReceipt(await api(`/receipts/${activeReceipt.record.receipt_id}/reparse`, { method: "POST" })); await refresh(); }
    catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }

  async function cancelReceipt() {
    if (!activeReceipt || !window.confirm("Отменить обработку этого чека? В таблицу он не попадёт.")) return;
    setBusy(true); setError("");
    try { setActiveReceipt(await api(`/receipts/${activeReceipt.record.receipt_id}/cancel`, { method: "POST" })); await refresh(); }
    catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }

  async function previewExpense(event) {
    event.preventDefault(); setBusy(true); setError("");
    const form = new FormData(event.currentTarget);
    const body = Object.fromEntries(form.entries()); body.amount = String(body.amount).replace(",", ".");
    try {
      setExpenseDraft(body);
      setExpensePreview(await api("/expenses/preview", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }));
    } catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }

  async function confirmExpense() {
    setBusy(true); setError("");
    try {
      const { month, day, week, article, name, amount, person, author, note } = expensePreview;
      const result = await api(`/expenses/${expensePreview.expense_id}/confirm`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ month, day, week, article, name, amount, person, author, note }) });
      setExpensePreview(null); setExpenseDraft(null); await refresh(); setNotice(`Трата добавлена в таблицу (строка ${result.sheet_rows?.[0] ?? "—"}).`);
    } catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }

  async function retry(kind, id) {
    setBusy(true); setError("");
    try {
      await api(`/${kind}/${id}/retry`, { method: "POST" });
      if (kind === "receipts") setActiveReceipt(await api(`/receipts/${id}`));
      await refresh(); setNotice("Запись успешно завершена.");
    } catch (e) { setError(e.message); }
    finally { setBusy(false); }
  }

  async function openReceipt(id) {
    setError("");
    try { setActiveReceipt(await api(`/receipts/${id}`)); setTab("receipt"); }
    catch (e) { setError(e.message); }
  }

  if (!authenticated) return <main className="login-wrap"><form className="login card" onSubmit={login}>
    <div className="brand-mark">₽</div><h1>Домашние покупки</h1><p className="muted">Войдите, чтобы продолжить</p>
    <label>Пароль<input autoComplete="current-password" type="password" value={password} onChange={(e) => setPassword(e.target.value)} required /></label>
    {error && <p className="error">{error}</p>}<button className="primary wide" disabled={busy}>{busy ? "Входим…" : "Войти"}</button>
  </form></main>;

  return <div className="app-shell">
    <header className="topbar"><div><div className="eyebrow">УЧЁТ ПОКУПОК</div><strong>Домашние покупки</strong></div><button className="icon-button" onClick={logout} title="Выйти">Выйти</button></header>
    {(error || notice) && <div className={`banner ${error ? "banner-error" : "banner-ok"}`} onClick={() => { setError(""); setNotice(""); }}>{error || notice}<button aria-label="Закрыть">×</button></div>}
    <main className="content">
      {tab === "receipt" && <section>
        <div className="section-heading"><div><h1>Чек</h1><p>Сфотографируйте чек или выберите файл</p></div></div>
        <label className="upload-card"><span className="upload-icon">＋</span><strong>{busy ? "Обрабатываю…" : "Загрузить чек"}</strong><small>JPG, PNG или PDF</small><input type="file" accept="image/jpeg,image/png,application/pdf" onChange={uploadReceipt} disabled={busy} /></label>
        {activeReceipt && <ReceiptEditor key={activeReceipt.record.receipt_id} data={activeReceipt} categories={options?.categories || []} busy={busy} onSave={saveItem} onConfirm={confirmReceipt} onRetry={() => retry("receipts", activeReceipt.record.receipt_id)} onReparse={reparseReceipt} onCancel={cancelReceipt} />}
      </section>}
      {tab === "expense" && <section><div className="section-heading"><div><h1>Новая трата</h1><p>Данные попадут в лист «Кредит» после подтверждения</p></div></div>
        {options && <ExpenseForm options={options.expenses} preview={expensePreview} initial={expenseDraft} busy={busy} onPreview={previewExpense} onConfirm={confirmExpense} onEdit={() => setExpensePreview(null)} onCancel={() => { setExpensePreview(null); setExpenseDraft(null); }} />}
      </section>}
      {tab === "history" && <section><div className="section-heading"><div><h1>История</h1><p>Чеки и траты из этого аккаунта</p></div><button className="secondary" onClick={() => refresh().catch((e) => setError(e.message))}>Обновить</button></div>
        <h2>Чеки</h2><div className="history-list">{receipts.length ? receipts.map(({ record, parsed }) => <article className="history-card" key={record.receipt_id}><div><strong>{record.filename || "Чек"}</strong><small>{new Date(record.received_at).toLocaleString("ru-RU")} · {statusLabel(record.status)}</small><small>{parsed?.store || record.error || record.receipt_id}</small></div><div className="history-actions"><button className="secondary" onClick={() => openReceipt(record.receipt_id)}>Открыть</button>{record.status === "write_failed" && <button className="primary" onClick={() => retry("receipts", record.receipt_id)} disabled={busy}>Повторить</button>}</div></article>) : <p className="muted empty">Чеков пока нет</p>}</div>
        <h2>Траты</h2><div className="history-list">{expenses.length ? expenses.map((item) => <article className="history-card" key={item.expense_id}><div><strong>{item.name} · {Number(item.amount).toLocaleString("ru-RU")} ₽</strong><small>{item.day} · {item.article} · {statusLabel(item.status)}</small>{item.error && <small className="error">{item.error}</small>}</div>{item.status === "write_failed" && <button className="primary" onClick={() => retry("expenses", item.expense_id)} disabled={busy}>Повторить</button>}</article>) : <p className="muted empty">Трат пока нет</p>}</div>
      </section>}
    </main>
    <nav className="bottom-nav"><button className={tab === "receipt" ? "active" : ""} onClick={() => setTab("receipt")}><span>▧</span>Чек</button><button className={tab === "expense" ? "active" : ""} onClick={() => { setExpensePreview(null); setTab("expense"); }}><span>＋</span>Трата</button><button className={tab === "history" ? "active" : ""} onClick={() => setTab("history")}><span>◷</span>История</button></nav>
  </div>;
}

function ReceiptEditor({ data, categories, busy, onSave, onConfirm, onRetry, onReparse, onCancel }) {
  const [items, setItems] = useState(data.parsed?.items || []);
  const parsed = data.parsed;
  if (!parsed) return <article className="card"><strong>{statusLabel(data.record.status)}</strong><p>{data.record.error || "\u0420\u0435\u0437\u0443\u043b\u044c\u0442\u0430\u0442 \u0440\u0430\u0437\u0431\u043e\u0440\u0430 \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u0435\u043d."}</p>{data.record.status === "write_failed" && <button className="primary" onClick={onRetry} disabled={busy}>{"\u041f\u043e\u0432\u0442\u043e\u0440\u0438\u0442\u044c \u0437\u0430\u043f\u0438\u0441\u044c"}</button>}{data.record.ocr_text && <button className="secondary" onClick={onReparse} disabled={busy}>{"\u041f\u043e\u0432\u0442\u043e\u0440\u043d\u044b\u0439 \u0440\u0430\u0437\u0431\u043e\u0440 OCR"}</button>}{!["written", "cancelled", "write_pending"].includes(data.record.status) && <button className="secondary" onClick={onCancel} disabled={busy}>{"\u041e\u0442\u043c\u0435\u043d\u0438\u0442\u044c \u0447\u0435\u043a"}</button>}</article>;
  const update = (index, key, value) => setItems((prev) => prev.map((item, i) => i === index ? { ...item, [key]: value } : item));
  return <div className="receipt-result">
    <div className="card receipt-meta"><div><small>МАГАЗИН</small><strong>{parsed.store || "Не определён"}</strong></div><div><small>ИТОГО В ЧЕКЕ</small><strong>{parsed.receipt_total == null ? "—" : `${parsed.receipt_total} ₽`}</strong></div><span className={`status-pill ${data.record.status === "written" ? "good" : parsed.needs_review ? "warn" : "good"}`}>{data.record.status === "written" ? "Записан" : parsed.needs_review ? "Проверьте данные" : "Проверьте перед записью"}</span></div>
    {parsed.validation_issues?.map((issue, i) => <p className="warning" key={i}>⚠ {issue.message}</p>)}
    {items.map((item, index) => <ReceiptItem key={index} item={item} index={index} categories={categories} onChange={(key, value) => update(index, key, value)} onSave={(changes) => onSave(index, changes)} busy={busy} locked={["written", "cancelled"].includes(data.record.status)} />)}
    {parsed.review_reason && <p className="warning">Нужна проверка: {parsed.review_reason}</p>}
    {data.record.status === "write_failed" && <p className="error">Запись не завершена: {data.record.error}</p>}
    {data.record.status === "written" ? <div className="success-card">{"\u0427\u0435\u043a \u0443\u0436\u0435 \u0437\u0430\u043f\u0438\u0441\u0430\u043d \u0432 Google Sheets"}</div> : data.record.status === "cancelled" ? <div className="warning">{"\u041e\u0431\u0440\u0430\u0431\u043e\u0442\u043a\u0430 \u0447\u0435\u043a\u0430 \u043e\u0442\u043c\u0435\u043d\u0435\u043d\u0430"}</div> : <><div className="button-row"><button className="secondary" onClick={onReparse} disabled={busy || !data.record.ocr_text || ["write_failed", "write_pending"].includes(data.record.status)}>{"\u041f\u043e\u0432\u0442\u043e\u0440\u043d\u044b\u0439 \u0440\u0430\u0437\u0431\u043e\u0440 OCR"}</button><button className="secondary" onClick={onCancel} disabled={busy || ["write_failed", "write_pending", "confirmed"].includes(data.record.status)}>{"\u041e\u0442\u043c\u0435\u043d\u0438\u0442\u044c"}</button></div><p className="muted">{"\u0421\u043e\u0445\u0440\u0430\u043d\u0438\u0442\u0435 \u0438\u0437\u043c\u0435\u043d\u0435\u043d\u0438\u044f \u043f\u043e\u0437\u0438\u0446\u0438\u0439 \u0434\u043e \u043f\u043e\u0434\u0442\u0432\u0435\u0440\u0436\u0434\u0435\u043d\u0438\u044f \u0447\u0435\u043a\u0430."}</p><button className="primary wide confirm" disabled={busy || !items.some((item) => !item.skipped)} onClick={data.record.status === "write_failed" ? onRetry : onConfirm}>{busy ? "\u0421\u043e\u0445\u0440\u0430\u043d\u044f\u044e\u2026" : data.record.status === "write_failed" ? "\u041f\u043e\u0432\u0442\u043e\u0440\u0438\u0442\u044c \u0437\u0430\u043f\u0438\u0441\u044c" : "\u041f\u043e\u0434\u0442\u0432\u0435\u0440\u0434\u0438\u0442\u044c \u0438 \u0437\u0430\u043f\u0438\u0441\u0430\u0442\u044c"}</button></>}
    <details className="ocr-details"><summary>Текст OCR</summary><pre>{data.record.ocr_text || "Нет текста"}</pre></details>
  </div>;
}

function ReceiptItem({ item, index, categories, onChange, onSave, busy, locked }) {
  return <article className={`card item-card ${item.skipped ? "item-skipped" : ""}`}>
    <div className="item-title"><span className="item-number">{index + 1}</span><div><small>{item.needs_review ? "ТРЕБУЕТ ПРОВЕРКИ" : "ТОВАР"}</small><strong>{item.product || "Без названия"}</strong></div></div>
    {item.review_reason && <p className="warning compact">{item.review_reason}</p>}
    <div className="form-grid">
      <label className="span-2">Название из чека<input value={item.product ?? ""} disabled={locked} onChange={(e) => onChange("product", e.target.value)} /></label>
      <label>Бренд<input value={item.brand ?? ""} disabled={locked} onChange={(e) => onChange("brand", e.target.value || null)} /></label>
      <label>Категория<select value={item.category ?? ""} disabled={locked} onChange={(e) => onChange("category", e.target.value || null)}><option value="">Не выбрана</option>{categories.map((x) => <option key={x}>{x}</option>)}</select></label>
      <label>Количество<input inputMode="decimal" value={item.quantity ?? ""} disabled={locked} onChange={(e) => onChange("quantity", e.target.value === "" ? null : Number(e.target.value.replace(",", ".")))} /></label>
      <label>Ед. количества<select value={item.quantity_unit ?? ""} disabled={locked} onChange={(e) => onChange("quantity_unit", e.target.value || null)}>{["", "кг", "г", "шт", "упак", "л", "мл"].map((x) => <option key={x} value={x}>{x || "—"}</option>)}</select></label>
      <label>Цена за ед.<input inputMode="decimal" value={item.unit_price ?? ""} disabled={locked} onChange={(e) => onChange("unit_price", e.target.value === "" ? null : Number(e.target.value.replace(",", ".")))} /></label>
      <label>Сумма позиции<input inputMode="decimal" value={item.total ?? ""} disabled={locked} onChange={(e) => onChange("total", e.target.value === "" ? null : Number(e.target.value.replace(",", ".")))} /></label>
      <label>Ед. цены<select value={item.unit_price_unit ?? ""} disabled={locked} onChange={(e) => onChange("unit_price_unit", e.target.value || null)}>{["", "кг", "шт", "упак", "л", "мл"].map((x) => <option key={x} value={x}>{x || "—"}</option>)}</select></label>
      <label>Скидка<select value={item.discount == null ? "" : String(item.discount)} disabled={locked} onChange={(e) => onChange("discount", e.target.value === "" ? null : e.target.value === "true")}><option value="">Не определена</option><option value="true">Да</option><option value="false">Нет</option></select></label>
    </div>
    {!locked && <div className="item-actions"><label className="check-label"><input type="checkbox" checked={!!item.skipped} onChange={(e) => onChange("skipped", e.target.checked)} /> Пропустить позицию</label><button className="secondary" onClick={() => onSave(Object.fromEntries(["product","brand","category","quantity","quantity_unit","unit_price","unit_price_unit","total","discount","skipped"].map((key) => [key, item[key]])))} disabled={busy}>Сохранить</button></div>}
  </article>;
}

function ExpenseForm({ options, preview, initial, busy, onPreview, onConfirm, onEdit, onCancel }) {
  if (preview) return <article className="card expense-preview"><span className="status-pill warn">Проверьте перед записью</span><h2>{preview.name}</h2><div className="preview-grid">{[["Месяц",preview.month],["День",preview.day],["Неделя",preview.week],["Статья",preview.article],["Сумма",`${preview.amount} ₽`],["Персона",preview.person],["Автор",preview.author],["Способ внесения","Веб"],["Примечание",preview.note || "—"]].map((pair,i)=><div key={i}><small>{pair[0]}</small><strong>{pair[1]}</strong></div>)}</div><div className="button-row"><button className="secondary" onClick={onCancel} disabled={busy}>Отменить</button><button className="secondary" onClick={onEdit} disabled={busy}>Изменить</button><button className="primary" onClick={onConfirm} disabled={busy}>{busy ? "Записываю…" : "Подтвердить запись"}</button></div></article>;
  return <form className="card expense-form" onSubmit={onPreview}>
    <div className="form-grid">
      <label>Месяц<select name="month" required defaultValue={initial?.month || ""}><option value="" disabled>Выберите месяц</option>{options.month.map((x) => <option key={x}>{x}</option>)}</select></label>
      <label>День<input type="date" name="day" required defaultValue={initial?.day || localToday()} /></label>
      <label>Неделя<select name="week" required defaultValue={initial?.week || ""}><option value="" disabled>Выберите неделю</option>{options.week.map((x) => <option key={x}>{x}</option>)}</select></label>
      <label>Статья<select name="article" required defaultValue={initial?.article || ""}><option value="" disabled>Выберите статью</option>{options.article.map((x) => <option key={x}>{x}</option>)}</select></label>
      <label className="span-2">Наименование<input name="name" maxLength="200" required placeholder="Например: продукты" defaultValue={initial?.name || ""} /></label>
      <label>Сумма факт<input name="amount" type="number" min="0.01" max="1000000000" step="0.01" inputMode="decimal" required placeholder="0,00" defaultValue={initial?.amount || ""} /></label>
      <label>Персона<select name="person" required defaultValue={initial?.person || ""}><option value="" disabled>Выберите персону</option>{options.person.map((x) => <option key={x}>{x}</option>)}</select></label>
      <label>Кто внёс<select name="author" required defaultValue={initial?.author || ""}><option value="" disabled>Выберите автора</option>{options.author.map((x) => <option key={x}>{x}</option>)}</select></label>
      <label className="span-2">Примечание<textarea name="note" maxLength="1000" rows="3" placeholder="Необязательно" defaultValue={initial?.note || ""} /></label>
    </div>
    <button className="primary wide" disabled={busy}>Проверить данные</button>
  </form>;
}

function statusLabel(status) {
  return ({ processing: "обработка", ocr_complete: "OCR готов", parse_complete: "разобран", review_pending: "ждёт подтверждения", confirmed: "подтверждён", write_pending: "запись…", write_failed: "ошибка записи", written: "записан", ocr_failed: "ошибка OCR", parse_failed: "ошибка разбора", draft: "черновик" })[status] || status || "неизвестно";
}

createRoot(document.getElementById("root")).render(<App />);
